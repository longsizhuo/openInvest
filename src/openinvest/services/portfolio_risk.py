"""Point-in-time inputs for portfolio risk. All interval keys are UTC instants.

The local daily-price table contains dates and can contain intraday or proxy
marks. Request one adjusted-price vintage per listing and bind each daily close
to its own regular session end. Retain the selected native inputs for replay.
"""
from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from yfinance.exceptions import YFException

from openinvest.calc.portfolio_risk import estimate_covariance, risk_contributions
from openinvest.calc.rebalance import infer_lot_size, plan_rebalance
from openinvest.calc.risk_budget import scale_to_target_vol
from openinvest.core.config import load_config
from openinvest.core.portfolio_manager import PortfolioManager
from openinvest.services.symbol_map import canonical_symbol
from openinvest.utils.market_observation import utc_time
from openinvest.utils.quotes import _holding_scale_matches, _native_contract, _reported_currency, is_eastmoney_fund


def _now() -> datetime:
    return datetime.now(UTC)


def _positive(value) -> bool:
    return pd.notna(value) and math.isfinite(value) and value > 0


def _chart(ticker, start, end, interval):
    try:
        frame = ticker.history(start=start, end=end, interval=interval, auto_adjust=False)
        if not frame.empty:
            return frame, ticker.history_metadata, None
    except (YFException, OSError) as exc:
        return None, None, f'{interval}_history_{type(exc).__name__}'
    return None, None, f'{interval}_history_unavailable'


def _listing(symbol, holding, start, end):
    listing = canonical_symbol(holding.get('yfinance_proxy') or symbol, holding.get('kind'))
    source = {'provider': 'yfinance', 'symbol': listing, 'basis': 'adjusted_close',
              'valuation_basis': 'split_adjusted_close', 'closes': {}}
    if symbol.startswith('FUND:') or is_eastmoney_fund(holding):
        return {**source, 'provider': 'eastmoney', 'reason': 'nav_valuation_and_publication_time_unverified'}
    if holding.get('proxy_kind') == 'gold_cny_per_gram' or listing != canonical_symbol(symbol, holding.get('kind')):
        return {**source, 'reason': 'proxy_is_not_native_position_quote'}

    ticker = yf.Ticker(listing)
    daily, meta, issue = _chart(ticker, start, end, '1d')
    received = _now()
    source['received_at'] = received.isoformat()
    if issue:
        return {**source, 'reason': issue}
    ccy, zone_name = meta.get('currency'), meta.get('exchangeTimezoneName')
    kind = meta.get('instrumentType')
    if meta.get('symbol') != listing or not zone_name:
        return {**source, 'reason': 'native_instrument_or_currency_unverified'}
    if kind == 'FUTURE':
        # A contracts-to-units multiplier and settlement accounting would be
        # needed to value a held futures contract from its quoted price.
        return {**source, 'reason': 'futures_contract_valuation_unavailable'}
    contract = _native_contract({'provider_symbol': listing, 'currency': ccy, 'instrument_type': kind}, listing)
    if contract is None or contract[0] != ccy or kind == 'MUTUALFUND':
        return {**source, 'reason': 'native_instrument_or_currency_unverified'}
    _, unit, aliases = contract
    source.update(currency=ccy, timezone=zone_name, unit=unit, instrument_type=kind)
    if not _holding_scale_matches(holding, ccy, unit, aliases):
        return {**source, 'reason': 'holding_and_native_scale_mismatch'}
    if not {'Close', 'Adj Close', 'Volume'}.issubset(daily) or daily.index.tz is None:
        return {**source, 'reason': 'adjusted_close_or_trade_evidence_unavailable'}

    latest_trade = utc_time(meta.get('regularMarketTime'))
    # Yahoo returns historical per-session tradingPeriods in intraday charts.
    # A regular closing hour copied from today's schedule would miss half days.
    _, schedule_meta, issue = _chart(ticker, start, end, '1h')
    schedule_at = _now()
    source['schedule_received_at'] = schedule_at.isoformat()
    if issue:
        return {**source, 'reason': issue}
    if schedule_meta.get('symbol') != listing or schedule_meta.get('exchangeTimezoneName') != zone_name:
        return {**source, 'reason': 'session_schedule_unavailable'}
    periods = schedule_meta.get('tradingPeriods')
    if not isinstance(periods, pd.DataFrame) or not {'start', 'end'}.issubset(periods):
        return {**source, 'reason': 'session_schedule_unavailable'}

    zone = ZoneInfo(zone_name)
    ends = {}
    for opening, closing in periods[['start', 'end']].itertuples(index=False, name=None):
        left, right = utc_time(opening), utc_time(closing)
        if left is not None and right is not None and left < right:
            day = left.astimezone(zone).date()
            ends[day] = max(right, ends.get(day, right))
    for i, (label, row) in enumerate(daily.iterrows()):
        stamp = ends.get(label.tz_convert(zone).date())
        if stamp is None or stamp > min(received, end):
            continue
        if i == len(daily) - 1 and (latest_trade is None or latest_trade < stamp):
            continue
        if all(_positive(row[col]) for col in ('Adj Close', 'Close', 'Volume')):
            source['closes'][stamp.isoformat()] = [float(row['Adj Close']), float(row['Close'])]
    if not source['closes']:
        source['reason'] = 'no_qualified_completed_close'
    return source


def _hourly_fx(ccy, base, start, end, wanted):
    """One unit of native currency in base. Require the exact completed FX bar."""
    pair = f'{ccy}{base}=X'
    source = {'provider': 'yfinance', 'symbol': pair, 'currency': base, 'unit': ccy,
              'basis': 'fx_rate', 'rates': {}}
    ticker = yf.Ticker(pair)
    frame, meta, issue = _chart(ticker, start, end, '1h')
    captured = _now()
    source['received_at'] = captured.isoformat()
    if issue:
        return {**source, 'reason': issue}
    if (meta.get('symbol') != pair or meta.get('currency') != base or meta.get('instrumentType') != 'CURRENCY'
            or not meta.get('exchangeTimezoneName') or frame.index.tz is None):
        return {**source, 'reason': 'fx_native_contract_unverified'}
    source['timezone'] = meta['exchangeTimezoneName']
    closes = frame['Close']
    # A started successor proves the preceding hourly interval was complete;
    # gaps at closures cannot lend a multi-hour bar a one-hour end timestamp.
    for label, value in closes.items():
        right = label + timedelta(hours=1)
        if right not in closes.index or right > captured or not _positive(value):
            continue
        stamp = right.tz_convert(UTC).isoformat()
        if stamp in wanted:
            source['rates'][stamp] = float(value)
    if not source['rates']:
        source['reason'] = 'no_fx_at_required_instants'
    return source


def load_return_panel(holdings: Mapping[str, dict], base_currency: str, *, frequency: str = 'daily',
                      lookback_days: int = 365, min_observations: int = 20) -> dict:
    """Capture a new market-data vintage. Replay prior as-ofs with their retained snapshot."""
    if not holdings or not _reported_currency(base_currency):
        raise ValueError('holdings and an ISO major-unit base currency are required')
    if not 1 <= lookback_days <= 729:
        raise ValueError('lookback_days must be in 1..729 for hourly market history')
    if frequency not in {'daily', 'weekly'} or min_observations < 2:
        raise ValueError('daily/weekly frequency and at least two observations are required')
    cutoff = _now()
    start = cutoff - timedelta(days=lookback_days)
    price_series = {}
    for symbol, holding in holdings.items():
        if symbol.startswith('CASH:'):
            ccy = symbol.removeprefix('CASH:')
            if not _reported_currency(ccy) or ccy == base_currency:
                raise ValueError('CASH: assets must be foreign cash in major currency units')
            price_series[symbol] = {'symbol': symbol, 'currency': ccy, 'basis': 'currency_unit',
                                    'unit': ccy, 'provider': 'cash'}
        else:
            price_series[symbol] = _listing(symbol, holding, start, cutoff)

    listed = [s for s in price_series.values() if s['basis'] != 'currency_unit']
    if listed:
        wanted = set().union(*(s['closes'] for s in listed))
    else:
        # A portfolio of only foreign currencies is marked once daily at 00:00 UTC.
        wanted = {stamp.isoformat() for stamp in pd.date_range(start, cutoff, freq='D', normalize=True, tz=UTC)}
    currencies = dict.fromkeys(s['currency'] for s in price_series.values()
                               if s.get('currency') and s['currency'] != base_currency)
    fx = {ccy: _hourly_fx(ccy, base_currency, start, cutoff, wanted) for ccy in currencies}
    snapshot = {'as_of': _now().isoformat(), 'base_currency': base_currency,
                'start': start.astimezone(UTC).isoformat(), 'assets': price_series, 'fx': fx}
    return align_return_panel(snapshot, frequency=frequency, min_observations=min_observations)


def align_return_panel(snapshot: dict, *, frequency: str, min_observations: int) -> dict:
    """Replay a captured snapshot. Daily pairs are exactly 24h, weekly pairs are Friday-to-Friday UTC."""
    if frequency not in {'daily', 'weekly'} or min_observations < 2:
        raise ValueError('daily/weekly frequency and at least two observations are required')
    at, start = utc_time(snapshot['as_of']), utc_time(snapshot['start'])
    if at is None or start is None or start >= at:
        raise ValueError('snapshot requires ordered, timezone-aware start and as_of')
    base, sources = snapshot['base_currency'], snapshot['assets']
    if not sources:
        raise ValueError('at least one asset is required')
    legs, coverage = {}, {}
    for symbol, native in sources.items():
        ccy = native.get('currency')
        cash = native['basis'] == 'currency_unit'
        fx = snapshot['fx'].get(ccy, {})
        reason = native.get('reason') or fx.get('reason')
        native_source = [] if cash else [native]
        for item in native_source + ([fx] if ccy and ccy != base else []):
            received = utc_time(item.get('received_at'))
            if not reason and (received is None or received > at):
                reason = 'observation_unavailable_as_of'
        if not reason and not cash:
            schedule_at = utc_time(native.get('schedule_received_at'))
            if native['basis'] != 'adjusted_close' or native['valuation_basis'] != 'split_adjusted_close':
                reason = 'inconsistent_price_basis'
            elif schedule_at is None or schedule_at > at:
                reason = 'session_schedule_unavailable_as_of'
        if not reason and ccy != base and (fx.get('basis'), fx.get('unit'), fx.get('currency')) != ('fx_rate', ccy, base):
            reason = 'fx_native_contract_unverified'

        # Each point consists of adjusted base value, native valuation close, and base/native FX.
        points = {}
        candidates = fx.get('rates', {}) if cash else native['closes']
        if not reason:
            for label in candidates:
                stamp = utc_time(label)
                if stamp is None:
                    raise ValueError('endpoint requires a timezone')
                if not start <= stamp <= at:
                    continue
                if not cash and stamp > utc_time(native['received_at']):
                    continue
                rate = 1.0 if ccy == base else fx['rates'].get(label)
                if rate is None or (ccy != base and stamp > utc_time(fx['received_at'])):
                    continue
                adj, price = (1.0, 1.0) if cash else native['closes'][label]
                if not all(_positive(v) for v in (adj, price, rate)):
                    raise ValueError('snapshot contains a non-positive or non-finite price or FX rate')
                points[stamp] = (adj * rate, price, rate)
        legs[symbol] = points
        coverage[symbol] = {'currency': ccy, 'eligible_endpoints': len(points),
                            'reason': reason or (None if points else 'no_aligned_native_and_fx_endpoints')}
        if points:
            coverage[symbol].update(first_endpoint=min(points).isoformat(), last_endpoint=max(points).isoformat())

    common = set.intersection(*(set(points) for points in legs.values()))
    step = timedelta(days=1 if frequency == 'daily' else 7)
    ends = sorted(stamp for stamp in common
                  if stamp - step in common and (frequency == 'daily' or stamp.weekday() == 4))
    panel = {'assets': list(sources), 'intervals': [((t - step).isoformat(), t.isoformat()) for t in ends],
             'returns': [[points[t][0] / points[t-step][0] - 1 for points in legs.values()] for t in ends]}
    ok = len(ends) >= min_observations
    result = {'status': 'ok' if ok else 'insufficient_coverage', 'panel': panel, 'snapshot': snapshot,
              'coverage': {'frequency': frequency, 'assets': coverage, 'common_endpoints': len(common),
                           'common_intervals': len(ends), 'min_observations': min_observations}}
    if not ok:
        result['coverage']['reason'] = ('no_simultaneous_endpoints' if not common
                                        else 'insufficient_fixed_duration_intervals')
    if ok:
        t = max(common)
        result.update(valuation_at=t.isoformat(), valuation={s: {'price': points[t][1],
                      'currency': sources[s]['currency'], 'fx': points[t][2]} for s, points in legs.items()})
    return result


def _project_orders(positions: dict, theoretical: dict, values: dict, cash_values: dict, reserves: dict,
                    nav: float, base: str, mode: str, band_pct: float) -> tuple[list, dict, dict, float]:
    """Project each settlement account independently using the same portfolio NAV."""
    grouped = defaultdict(list)
    for s, p in positions.items():
        grouped[p['currency']].append({**p, 'target_pct': theoretical['weights'][s]})
    cash_after = dict(cash_values)
    after = values.copy()
    rows = []
    fees = 0.0
    for ccy, group in grouped.items():
        reserve = reserves.get(ccy, 0.)
        cash_target = theoretical['cash_weight'] if ccy == base else theoretical['weights'][f'CASH:{ccy}']
        plan = plan_rebalance(group, total=nav, cash=cash_values.get(ccy, 0.),
                              target_stock_pct=sum(p['target_pct'] for p in group), target_cash_pct=cash_target,
                              band_pct=band_pct, mode=mode, currency=base, cash_floor=reserve)
        for row in plan['rows']:
            s = row['symbol']
            p = positions[s]
            # Settle using the full quantity before rounding the displayed base amount.
            amount = row['units'] * (p['price'] * p['fx'])
            delta = -amount if row['action'] == 'SELL' else amount
            fee = row.get('fee', 0.)
            after[s] += delta
            cash_after[ccy] = cash_after.get(ccy, 0.) - delta - fee
            fees += fee
            rows.append({**row, 'amount': amount, 'fee': fee, 'amount_currency': base, 'fee_currency': base,
                         'currency': ccy, 'fx': p['fx'],
                         'target_source': 'target_vol'})
    rows.sort(key=lambda r: ('SELL', 'BUY', 'NONE').index(r['action']))
    return rows, after, cash_after, fees


def build_target_vol_plan(pm: PortfolioManager, base: str, target: float, fee_bps: float | None, *,
                          mode: str, band_pct: float, frequency: str, shrinkage: float) -> dict:
    """Scale current exposures, then project the allowed orders at the last common close.

    Orders settle in the asset's native currency. Each currency can fund purchases
    only from its own cash and net sale proceeds. Costs and values below are in base.
    """
    if not math.isfinite(target) or target < 0:
        raise ValueError('target_vol 必须是非负的年化波动率小数')
    if fee_bps is None or not 0 <= fee_bps < 10000:
        raise ValueError('请用 fee_bps 明确每笔单边费率（基点，0 表示免佣）')
    if frequency not in {'daily', 'weekly'} or not 0 <= shrinkage <= 1:
        raise ValueError('frequency 须为 daily/weekly，shrinkage 须介于 0 和 1')

    cash = pm.cash
    orders = pm.pending_fund_orders()
    pending_symbols = {o['symbol'] for o in orders}
    holdings = {h['symbol']: h for h in pm.holdings if h['symbol'] in pending_symbols or
                (not h.get('is_tracking_only') and h['units'] > 0)}
    if any(symbol.startswith('CASH:') for symbol in holdings):
        raise ValueError('CASH: 标识仅用于账本现金余额')
    strategy = pm.strategy.metadata
    cash_fraction = float(strategy['target_allocation_cash'])
    if not 0 <= cash_fraction <= 1:
        raise ValueError('策略现金比例须介于 0 和 1')
    managed = {a['symbol']: a for a in strategy['target_assets']}
    currencies = {c for c, amount in cash.items() if amount}
    currencies.update(h['cost_currency'] for h in holdings.values())
    currencies.update(o['currency'] for o in orders)
    fx_assets = {c: f'CASH:{c}' for c in sorted(currencies - {base})}
    universe = {**holdings, **{s: {} for s in fx_assets.values()}}
    if not universe:
        nav = cash.get(base, 0.)
        if nav <= 0 or not math.isfinite(nav):
            raise ValueError('账户总资产须为正有限值')
        current = {'weights': {}, 'volatility': 0., 'contributions': {}, 'shares': {}}
        return {'status': 'ok', 'mode': mode, 'band_pct': band_pct, 'base_currency': base,
                'total_value': nav, 'rows': [], 'coverage': {'reason': 'base_cash_only'},
                'totals': {'cash_after': nav, 'total_value_after': nav, 'cash_after_by_currency': cash,
                           'fees': 0., 'n_trades': 0},
                'snapshot': {'base_currency': base, 'as_of': _now().isoformat(), 'account': {'cash': cash}},
                'risk': {'covariance': None, 'current': current,
                         'theoretical': {'weights': {}, 'cash_weight': 1., 'volatility': 0., 'target': target,
                                         'gap': target, 'active_limits': ['no_risky_exposure']},
                         'achievable': {**current, 'gap': target}}}

    market = load_return_panel(universe, base, frequency=frequency)
    report = {'status': market['status'], 'mode': mode, 'band_pct': band_pct, 'base_currency': base,
              'coverage': market['coverage'], 'snapshot': market['snapshot']}
    if market['status'] != 'ok':
        return {**report, 'error': '共同收盘收益区间不足，详见各资产覆盖报告'}
    valuation = market['valuation']
    valuation_at = datetime.fromisoformat(market['valuation_at'])
    age = datetime.fromisoformat(market['snapshot']['as_of']) - valuation_at
    if age > timedelta(days=load_config().staleness.hard_abort_stale_days):
        return {**report, 'status': 'stale_valuation', 'valuation_at': valuation_at.isoformat(),
                'error': '最新共同收盘超过账户行情时效上限'}

    all_crypto = not fx_assets and all(
        source['instrument_type'] == 'CRYPTOCURRENCY' for source in market['snapshot']['assets'].values())
    periods_per_year = 52 if frequency == 'weekly' else (365 if all_crypto else 252)
    covariance = estimate_covariance(market['panel'], {
        'frequency': frequency, 'periods_per_year': periods_per_year, 'shrinkage': shrinkage})
    rates = {base: 1., **{ccy: valuation[s]['fx'] for ccy, s in fx_assets.items()}}
    cash_values = {c: amount * rates[c] for c, amount in cash.items() if amount}
    pending = defaultdict(float)
    for order in orders:
        pending[order['symbol']] += order['amount'] * rates[order['currency']]

    values = {s: cash_values.get(ccy, 0.) for ccy, s in fx_assets.items()}
    floors, locked, positions = {}, {}, {}
    for symbol, holding in holdings.items():
        mark = valuation[symbol]
        price_base = mark['price'] * mark['fx']
        units = 0. if holding.get('is_tracking_only') else holding['units']
        frozen_units = holding.get('frozen_units', 0.)
        if not 0 <= frozen_units <= units:
            raise ValueError(f'{symbol} 的冻结数量超出账本持仓')
        outstanding = pending.get(symbol, 0.)
        values[symbol] = units * price_base + outstanding
        floors[symbol] = frozen_units * price_base + outstanding
        if symbol not in managed:
            locked[symbol] = '不在策略的管理范围'
            continue
        lot, note = infer_lot_size(symbol, holding['kind'], by_amount=is_eastmoney_fund(holding))
        if holding.get('lot_size') is not None:
            lot = holding['lot_size']
            if type(lot) is not int or lot < 1:
                raise ValueError(f'{symbol} 的 lot_size 必须是正整数')
        elif note and (symbol.endswith('.HK') or symbol.startswith('68') and symbol.endswith('.SS')):
            locked[symbol] = note
            continue
        sell_rate = holding.get('sell_fee_pct')
        if sell_rate is None:
            sell_rate = managed[symbol].get('sell_fee_pct')
        positions[symbol] = {'symbol': symbol, 'value': values[symbol], **mark, 'lot_size': lot,
                             'buy_fee_rate': fee_bps / 10000,
                             'sell_fee_rate': fee_bps / 10000 if sell_rate is None else sell_rate}
        if lot is None:
            positions[symbol]['amount_step'] = mark['fx']  # one whole unit of settlement currency

    nav = math.fsum(values.values()) + cash_values.get(base, 0.)
    if nav <= 0 or not math.isfinite(nav):
        raise ValueError('账户总资产须为正有限值')
    weights = {s: value / nav for s, value in values.items()}
    funding = {s: fx_assets[p['currency']] for s, p in positions.items() if p['currency'] != base}
    cash_legs = set(funding.values())
    limits = {'frozen': [*locked, *(s for s in fx_assets.values() if s not in cash_legs)],
              'funding_assets': funding, 'min_cash': cash_fraction, 'cash_reserve_assets': list(fx_assets.values()),
              'min_weights': {s: v / nav for s, v in floors.items() if v}}
    theoretical = scale_to_target_vol(weights, covariance, target, limits)
    # Protect the account-wide reserve in the currencies where the continuous plan leaves cash.
    cash_targets = {base: theoretical['cash_weight'],
                    **{ccy: theoretical['weights'][s] for ccy, s in fx_assets.items()}}
    positive_cash = sum(max(w, 0.) for w in cash_targets.values())
    debt = -sum(min(w, 0.) for w in cash_targets.values())
    reserve_share = min((cash_fraction + debt) / positive_cash, 1.) if positive_cash else 0.
    reserves = {ccy: nav * (w * reserve_share if w > 0 else w) for ccy, w in cash_targets.items()}
    rows, after, cash_after, fees = _project_orders(
        positions, theoretical, values, cash_values, reserves, nav, base, mode, band_pct)
    for ccy, s in fx_assets.items():
        after[s] = cash_after.get(ccy, 0.)
    nav_after = nav - fees
    if nav_after <= 0:
        raise ValueError('费用已耗尽组合净资产')
    achieved_weights = {s: v / nav_after for s, v in after.items()}
    achievable = risk_contributions(achieved_weights, covariance)
    account = {'cash': cash, 'positions': positions, 'values_base': values, 'frozen': locked,
               'pending_values_base': dict(pending), 'limits': limits, 'cash_reserves_base': reserves,
               'fee_bps': fee_bps, 'valuation_at': market['valuation_at']}
    return {**report, 'snapshot': {**market['snapshot'], 'account': account},
            'valuation_at': market['valuation_at'], 'total_value': nav, 'rows': rows,
            'totals': {'fees': fees, 'total_value_after': nav_after, 'cash_after': sum(cash_after.values()),
                       'cash_after_by_currency': {c: value / rates[c] for c, value in cash_after.items()},
                       'n_trades': sum(r['action'] != 'NONE' for r in rows)},
            'risk': {'covariance': covariance, 'current': {**risk_contributions(weights, covariance),
                                                          'weights': weights},
                     'theoretical': theoretical,
                     'achievable': {**achievable, 'weights': achieved_weights, 'gap': target - achievable['volatility']}}}
